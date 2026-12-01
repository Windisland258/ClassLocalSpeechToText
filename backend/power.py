"""OS power / scheduling helpers so recording keeps running while the window is hidden.

- keep_awake(): SetThreadExecutionState → no automatic sleep while recording.
- disable_background_throttling(): opt the process out of Windows 11 EcoQoS / power throttling,
  which otherwise slows down processes whose windows are not in the foreground.
- set_high_priority(): ABOVE_NORMAL priority while recording (games / heavy apps in front).
"""

from __future__ import annotations

import logging
import sys
import threading

logger = logging.getLogger("classscribe.power")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040

_IS_WIN = sys.platform == "win32"


class _KeepAwakeThread:
    """ES_CONTINUOUS is per-thread, so a dedicated long-lived thread owns the request."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._caffeinate = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="keep-awake", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self._thread = None

    def _run(self) -> None:
        if _IS_WIN:
            import ctypes

            k32 = ctypes.windll.kernel32
            flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
            if not k32.SetThreadExecutionState(flags):
                k32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            # Re-assert periodically (some OEM power tools reset it)
            while not self._stop.wait(60):
                k32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            k32.SetThreadExecutionState(ES_CONTINUOUS)
        elif sys.platform == "darwin":
            import os
            import subprocess

            try:
                self._caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            except Exception:
                self._caffeinate = None
            self._stop.wait()
            if self._caffeinate:
                self._caffeinate.terminate()
        else:
            self._stop.wait()


_keeper = _KeepAwakeThread()


def keep_awake(enabled: bool) -> None:
    try:
        if enabled:
            _keeper.start()
        else:
            _keeper.stop()
    except Exception:
        logger.exception("keep_awake failed")


def disable_background_throttling() -> bool:
    """Opt out of EcoQoS / execution-speed throttling for this process (Windows 10 1709+)."""
    if not _IS_WIN:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]

        ProcessPowerThrottling = 4
        PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
        PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION = 0x4
        state = PROCESS_POWER_THROTTLING_STATE(
            1,
            PROCESS_POWER_THROTTLING_EXECUTION_SPEED | PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION,
            0,  # 0 in StateMask = throttling OFF for the bits in ControlMask
        )
        k32 = ctypes.windll.kernel32
        k32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        ok = k32.SetProcessInformation(k32.GetCurrentProcess(), ProcessPowerThrottling, ctypes.byref(state), ctypes.sizeof(state))
        return bool(ok)
    except Exception:
        logger.debug("SetProcessInformation(ProcessPowerThrottling) unavailable", exc_info=True)
        return False


def set_high_priority(enabled: bool) -> None:
    if not _IS_WIN:
        return
    try:
        import ctypes

        ABOVE_NORMAL = 0x00008000
        NORMAL = 0x00000020
        k32 = ctypes.windll.kernel32
        k32.SetPriorityClass(k32.GetCurrentProcess(), ABOVE_NORMAL if enabled else NORMAL)
    except Exception:
        logger.debug("SetPriorityClass failed", exc_info=True)
