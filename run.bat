@echo off
setlocal
rem ClassScribe developer launcher: creates .venv on first run, installs dependencies, starts the app.
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

if not exist ".venv\Scripts\python.exe" (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ClassScribe] Python not found. Installing Python 3.12 via winget...
        winget install --id Python.Python.3.12 -e --accept-package-agreements --accept-source-agreements
        echo Please close this window and run run.bat again.
        pause
        exit /b 0
    )
    echo [ClassScribe] Creating virtual environment...
    python -m venv .venv || (echo [ERROR] venv failed & pause & exit /b 1)
    set NEED_INSTALL=1
)

rem Re-install when requirements.txt changed since the last successful install
fc /b requirements.txt ".venv\.installed-requirements.txt" >nul 2>&1 || set NEED_INSTALL=1

if defined NEED_INSTALL (
    echo [ClassScribe] Installing dependencies...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>&1
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ClassScribe] PyPI failed, retrying with mirror...
        ".venv\Scripts\python.exe" -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple || (echo [ERROR] dependency install failed & pause & exit /b 1)
    )
    ".venv\Scripts\python.exe" -m pip install -r requirements-optional.txt >nul 2>&1
    nvidia-smi >nul 2>&1 && ".venv\Scripts\python.exe" -m pip install -r requirements-gpu.txt
    copy /y requirements.txt ".venv\.installed-requirements.txt" >nul
)

title ClassScribe
if /i "%1"=="check" (
    ".venv\Scripts\python.exe" selfcheck.py %2 %3 %4
    pause
    exit /b
)
if /i "%1"=="web" (
    ".venv\Scripts\python.exe" launcher.py --mode web --host 0.0.0.0 --port 8765
) else (
    rem pythonw = no console: closing this black window can no longer stop the app or a recording
    start "" ".venv\Scripts\pythonw.exe" launcher.py --mode desktop --port 8765
    echo [ClassScribe] Starting... this window closes by itself.
    ".venv\Scripts\python.exe" launcher.py --mode wait --port 8765
)
if errorlevel 1 (
    echo.
    echo [ERROR] ClassScribe exited with an error. Log: data\logs\classscribe.log
    pause
)
