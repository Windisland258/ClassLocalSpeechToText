# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for ClassScribe (onedir). Build with build_release.bat.
#   set CLASSSCRIBE_BUNDLE_GPU=1  → also bundle NVIDIA cuBLAS/cuDNN wheels (≈1 GB) if installed
import os
from importlib.util import find_spec

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

datas = [("frontend", "frontend"), ("locales", "locales"), ("glossary", "glossary")]
binaries = []
hidden = ["backend.overlay", "selfcheck", "tkinter", "tkinter.messagebox"]

for pkg in ("faster_whisper", "docx", "zhconv", "soundcard"):
    datas += collect_data_files(pkg)  # Silero VAD onnx, Word template, zh dict, WASAPI cffi headers
for pkg in ("ctranslate2", "onnxruntime", "av"):
    binaries += collect_dynamic_libs(pkg)  # av: FFmpeg DLLs for decoding uploads and Opus-compressing recordings
hidden += collect_submodules("uvicorn") + collect_submodules("websockets") + collect_submodules("av") + ["httptools", "python_multipart"]

for opt in ("pyaudiowpatch", "sounddevice", "_sounddevice_data", "sherpa_onnx"):
    if find_spec(opt) is not None:
        hidden.append(opt)
        binaries += collect_dynamic_libs(opt)
        datas += collect_data_files(opt)

if os.environ.get("CLASSSCRIBE_BUNDLE_GPU") == "1" and find_spec("nvidia") is not None:
    for sub in ("nvidia.cublas", "nvidia.cudnn", "nvidia.cuda_runtime"):
        if find_spec(sub) is not None:
            binaries += collect_dynamic_libs(sub)

excludes = ["torch", "tensorflow", "matplotlib", "pandas", "scipy", "IPython", "PyQt5", "PyQt6", "PySide6", "notebook", "pytest"]
if os.environ.get("CLASSSCRIBE_BUNDLE_GPU") != "1":
    excludes.append("nvidia")

a = Analysis(
    ["launcher.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="ClassScribe",
    console=False,          # no black console window for end users
    upx=False,
    icon=None,
)
exe_debug = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="ClassScribe-debug",
    console=True,           # same app with a console: shows logs, useful for troubleshooting
    upx=False,
    icon=None,
)
coll = COLLECT(exe, exe_debug, a.binaries, a.datas, name="ClassScribe", upx=False)
