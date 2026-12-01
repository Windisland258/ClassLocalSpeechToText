"""Hardware detection and inference-plan selection (GPU high-performance vs. CPU laptop mode)."""

from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

logger = logging.getLogger("classscribe.hardware")

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


@dataclass
class HardwareInfo:
    os: str
    cpu_name: str
    cpu_logical: int
    cpu_physical: int
    ram_gb: float
    cuda_devices: int = 0
    gpu_name: str = ""
    vram_gb: float = 0.0
    apple_silicon: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class InferencePlan:
    device: str  # cuda | cpu
    compute_type: str  # float16 | int8_float16 | int8
    model: str
    cpu_threads: int
    tier: str  # gpu_high | gpu_mid | gpu_low | cpu_balanced | cpu_lite
    beam_size: int
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def add_nvidia_dll_dirs() -> list[str]:
    """Make cuBLAS / cuDNN DLLs from pip packages (nvidia-cublas-cu12, nvidia-cudnn-cu12) loadable on Windows."""
    added: list[str] = []
    if sys.platform != "win32":
        return added
    roots = [Path(p) for p in sys.path if p and Path(p).name.lower() == "site-packages"]
    if getattr(sys, "frozen", False):
        roots.append(Path(getattr(sys, "_MEIPASS", "")))
    for root in roots:
        nv = root / "nvidia"
        if not nv.is_dir():
            continue
        for bin_dir in nv.glob("*/bin"):
            try:
                os.add_dll_directory(str(bin_dir))
                os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
                added.append(str(bin_dir))
            except (OSError, AttributeError):
                pass
    return added


def _ram_gb() -> float:
    try:
        import psutil

        return round(psutil.virtual_memory().total / 1024**3, 1)
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            return round(stat.ullTotalPhys / 1024**3, 1)
        except Exception:
            pass
    try:
        return round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3, 1)
    except (ValueError, OSError, AttributeError):
        return 8.0


def _physical_cores(logical: int) -> int:
    try:
        import psutil

        n = psutil.cpu_count(logical=False)
        if n:
            return int(n)
    except Exception:
        pass
    return max(1, logical // 2)


def _cpu_name() -> str:
    if sys.platform == "win32":
        try:
            import winreg

            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        except Exception:
            pass
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=3)
            if out.stdout.strip():
                return out.stdout.strip()
        except Exception:
            pass
    return platform.processor() or platform.machine()


def _query_nvidia_smi() -> tuple[str, float]:
    exe = shutil.which("nvidia-smi")
    if not exe and sys.platform == "win32":
        cand = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe"
        exe = str(cand) if cand.exists() else None
    if not exe:
        return "", 0.0
    try:
        out = subprocess.run(
            [exe, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=6,
            creationflags=_NO_WINDOW,
        )
        best_name, best_mem = "", 0.0
        for line in out.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2:
                mem_gb = float(parts[1]) / 1024.0
                if mem_gb > best_mem:
                    best_name, best_mem = parts[0], mem_gb
        return best_name, round(best_mem, 1)
    except Exception:
        return "", 0.0


def detect() -> HardwareInfo:
    logical = os.cpu_count() or 4
    info = HardwareInfo(
        os=f"{platform.system()} {platform.release()} ({platform.machine()})",
        cpu_name=_cpu_name(),
        cpu_logical=logical,
        cpu_physical=_physical_cores(logical),
        ram_gb=_ram_gb(),
        apple_silicon=sys.platform == "darwin" and platform.machine().lower() in ("arm64", "aarch64"),
    )

    add_nvidia_dll_dirs()
    try:
        import ctranslate2

        info.cuda_devices = int(ctranslate2.get_cuda_device_count())
    except Exception as exc:  # CTranslate2 missing or its CUDA runtime is broken
        info.notes.append(f"ctranslate2 CUDA probe failed: {exc}")
        info.cuda_devices = 0

    if info.cuda_devices > 0:
        info.gpu_name, info.vram_gb = _query_nvidia_smi()
        if not info.gpu_name:
            info.gpu_name = "NVIDIA GPU"
    if info.apple_silicon:
        # CTranslate2 has no Metal/MPS backend; Apple Silicon runs int8 on CPU via Apple Accelerate.
        info.notes.append("apple_silicon_cpu")
    return info


def _auto_threads(info: HardwareInfo, power_saving: bool, strong: bool) -> int:
    """Laptop-friendly thread counts: more threads rarely help CTranslate2 on hybrid (P/E-core) CPUs
    and only make fans spin up."""
    phys = max(1, info.cpu_physical)
    if power_saving:
        return max(2, min(3, phys - 1 if phys > 2 else phys))
    return max(2, min(6 if strong else 4, phys))


def plan_inference(info: HardwareInfo, compute_mode: str = "auto", model: str = "auto") -> InferencePlan:
    """Choose device / precision / model / threads.

    compute_mode: auto | gpu | cpu. model: auto | explicit whisper id.
    """
    want_gpu = compute_mode in ("auto", "gpu") and info.cuda_devices > 0
    if compute_mode == "gpu" and info.cuda_devices == 0:
        reason = "gpu_requested_but_unavailable"
    else:
        reason = ""

    if want_gpu:
        vram = info.vram_gb
        if vram >= 8 or (vram == 0 and compute_mode == "gpu"):
            plan = InferencePlan("cuda", "float16", "large-v3-turbo", 4, "gpu_high", 5)
        elif vram >= 4 or vram == 0:
            plan = InferencePlan("cuda", "int8_float16", "large-v3-turbo", 4, "gpu_mid", 4)
        else:
            plan = InferencePlan("cuda", "int8_float16", "small", 4, "gpu_low", 4)
    else:
        power_saving = compute_mode == "cpu"
        strong = info.ram_gb >= 12 and info.cpu_physical >= 6 and not power_saving
        threads = _auto_threads(info, power_saving, strong)
        very_strong = info.ram_gb >= 16 and info.cpu_physical >= 10 and info.cpu_logical >= 16 and not power_saving
        if very_strong:
            # e.g. Core i7/i9 H-series, Ryzen 7/9: large-v3-turbo int8 keeps up in real time and is far
            # better than small at Japanese homophones (国王/国語, 政党/正当) and proper names.
            plan = InferencePlan("cpu", "int8", "large-v3-turbo", min(8, info.cpu_physical), "cpu_strong", 2)
        elif strong:
            plan = InferencePlan("cpu", "int8", "small", threads, "cpu_balanced", 2)
        elif info.ram_gb >= 6 and info.cpu_physical >= 4:
            plan = InferencePlan("cpu", "int8", "small", threads, "cpu_lite", 1)
        else:
            plan = InferencePlan("cpu", "int8", "base", threads, "cpu_lite", 1)

    if model and model != "auto":
        plan.model = model
        if plan.device == "cpu" and model in ("medium", "large-v3") or (plan.device == "cpu" and model == "large-v3-turbo" and plan.tier != "cpu_strong"):
            plan.beam_size = 1  # keep big models responsive on CPU
    plan.reason = reason
    return plan


def cpu_fallback_plan(info: HardwareInfo, model: str = "auto") -> InferencePlan:
    plan = plan_inference(info, "cpu", "auto")
    plan.tier = "cpu_fallback"
    if model != "auto" and model in ("tiny", "base", "small"):
        plan.model = model
    return plan
