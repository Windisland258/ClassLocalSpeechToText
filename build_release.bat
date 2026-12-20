@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
rem -----------------------------------------------------------------------------
rem  ClassScribe one-click release build (PyInstaller, onedir)
rem    build_release.bat                     -> dist\ClassScribe + release\ClassScribe-win64.zip
rem    (models\sensevoice-small is always bundled: works offline on any laptop)
rem    build_release.bat --with-model large-v3-turbo -> also bundle the 1.6 GB polishing model (GPU / fast PCs)
rem    build_release.bat --gpu               -> also bundle NVIDIA cuBLAS/cuDNN (large, GPU PCs only)
rem -----------------------------------------------------------------------------
set BUNDLE_MODEL=
set CLASSSCRIBE_BUNDLE_GPU=
:args
if "%~1"=="" goto argsdone
if /i "%~1"=="--with-model" (
    set "BUNDLE_MODEL=%~2"
    shift
    shift
    goto args
)
if /i "%~1"=="--gpu" (
    set CLASSSCRIBE_BUNDLE_GPU=1
    shift
    goto args
)
shift
goto args
:argsdone

if not exist ".venv\Scripts\python.exe" (
    echo [1/5] Creating .venv ...
    python -m venv .venv || goto fail
)
set PY=.venv\Scripts\python.exe

echo [2/5] Installing build dependencies ...
"%PY%" -m pip install --upgrade pip >nul
"%PY%" -m pip install -r requirements.txt "pyinstaller>=6.16" || goto fail
"%PY%" -m pip install -r requirements-optional.txt
if defined CLASSSCRIBE_BUNDLE_GPU "%PY%" -m pip install -r requirements-gpu.txt

echo [3/5] Self-check (source) ...
"%PY%" selfcheck.py --ja || echo [WARN] self-check reported problems, see above. Continuing build...

echo [4/5] PyInstaller ...
if exist build rmdir /s /q build
if exist dist\ClassScribe rmdir /s /q dist\ClassScribe
"%PY%" -m PyInstaller --noconfirm --clean ClassScribe.spec || goto fail

xcopy /y /q docs\*.txt dist\ClassScribe\ >nul
copy /y README.md dist\ClassScribe\ >nul
copy /y LICENSE dist\ClassScribe\LICENSE.txt >nul
copy /y THIRD_PARTY_NOTICES.md dist\ClassScribe\ >nul
xcopy /e /i /y /q licenses "dist\ClassScribe\licenses" >nul
if exist "models\sensevoice-small\model.int8.onnx" (
    echo Bundling core model sensevoice-small ...
    xcopy /e /i /y "models\sensevoice-small" "dist\ClassScribe\models\sensevoice-small" >nul
) else (
    echo [WARN] models\sensevoice-small missing - start the app once so it downloads, then rebuild.
)
if defined BUNDLE_MODEL (
    if exist "models\%BUNDLE_MODEL%\model.bin" (
        echo Bundling model %BUNDLE_MODEL% ...
        xcopy /e /i /y "models\%BUNDLE_MODEL%" "dist\ClassScribe\models\%BUNDLE_MODEL%" >nul
    ) else (
        echo [WARN] models\%BUNDLE_MODEL% not found - start the app once to download it, then rebuild.
    )
)

echo [5/5] Self-check (packaged exe) and zip ...
set CLASSSCRIBE_NO_OPEN=1
"dist\ClassScribe\ClassScribe-debug.exe" --selfcheck --ja || echo [WARN] packaged self-check reported problems: dist\ClassScribe\selfcheck_report.txt
if not exist release mkdir release
if exist dist\ClassScribe\selfcheck_report.txt move /y dist\ClassScribe\selfcheck_report.txt release\selfcheck_packaged.txt >nul
powershell -NoProfile -Command "Compress-Archive -Path 'dist\ClassScribe\*' -DestinationPath 'release\ClassScribe-win64.zip' -Force" || goto fail

echo.
echo ============================================================
echo  Done:  release\ClassScribe-win64.zip
echo  Send the zip; your friend unzips it and double-clicks ClassScribe.exe
echo ============================================================
if not defined CS_NOPAUSE pause
exit /b 0

:fail
echo.
echo [ERROR] Build failed. Scroll up for the first error message.
if not defined CS_NOPAUSE pause
exit /b 1
