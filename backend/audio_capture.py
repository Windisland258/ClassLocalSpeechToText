"""Native audio capture that runs in background threads, independent of any window or focus.

Sources:
- "mic":       a microphone / line-in device.
- "loopback":  WASAPI loopback of a playback device (whatever the PC is playing: Zoom, Teams,
               browser videos, recorded lectures). Works with the window minimized; on most drivers it
               also works with the speakers muted, because loopback taps the stream before the endpoint volume.

Backends (tried in order): PyAudioWPatch (Windows, best loopback) → soundcard (Windows/macOS/Linux)
→ sounddevice (microphone only).
Device ids look like "<backend>::<device name>" so they survive device re-enumeration.
"""

from __future__ import annotations

import logging
import sys
import threading
from dataclasses import asdict, dataclass
from typing import Callable

import numpy as np

logger = logging.getLogger("classscribe.audio")

IS_WIN = sys.platform == "win32"
OnData = Callable[[np.ndarray], None]  # float32 array (frames, channels)

# PortAudio is not thread-safe: one thread in Pa_Terminate while another is in Pa_Initialize ends the whole
# process with an access violation (seen when the window asked for the device list twice at once). Every
# initialise / enumerate / open / close / terminate goes through this lock. Audio callbacks never take it.
_PA_LOCK = threading.RLock()


@dataclass
class DeviceInfo:
    id: str
    name: str
    backend: str
    kind: str  # mic | loopback
    is_default: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


class CaptureError(RuntimeError):
    pass


def _com_init() -> None:
    if IS_WIN:
        try:
            import ctypes

            ctypes.windll.ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED
        except Exception:
            pass


# --------------------------------------------------------------------------- PyAudioWPatch


class _PyAudioWPatchBackend:
    name = "pyaudiowpatch"

    def __init__(self) -> None:
        import pyaudiowpatch  # noqa: F401  (raises ImportError if missing)

        self.pa_mod = pyaudiowpatch

    def _enumerate(self, pa) -> tuple[list[dict], list[dict], dict]:
        wasapi = pa.get_host_api_info_by_type(self.pa_mod.paWASAPI)
        mics, loops = [], []
        for i in range(pa.get_device_count()):
            d = pa.get_device_info_by_index(i)
            if d.get("hostApi") != wasapi["index"]:
                continue
            if d.get("isLoopbackDevice"):
                loops.append(d)
            elif d.get("maxInputChannels", 0) > 0:
                mics.append(d)
        return mics, loops, wasapi

    def list(self, kind: str) -> list[DeviceInfo]:
        with _PA_LOCK:
            return self._list(kind)

    def _list(self, kind: str) -> list[DeviceInfo]:
        pa = self.pa_mod.PyAudio()
        try:
            mics, loops, wasapi = self._enumerate(pa)
            if kind == "mic":
                default_idx = wasapi.get("defaultInputDevice", -1)
                return [DeviceInfo(f"{self.name}::{d['name']}", d["name"], self.name, "mic", d["index"] == default_idx) for d in mics]
            default_name = ""
            try:
                default_name = pa.get_default_wasapi_loopback()["name"]
            except Exception:
                out_idx = wasapi.get("defaultOutputDevice", -1)
                if out_idx >= 0:
                    default_name = pa.get_device_info_by_index(out_idx)["name"]
            return [
                DeviceInfo(f"{self.name}::{d['name']}", d["name"], self.name, "loopback", bool(default_name) and d["name"].startswith(default_name))
                for d in loops
            ]
        finally:
            pa.terminate()

    def open(self, kind: str, name: str | None) -> "_PyAudioStream":
        with _PA_LOCK:
            return _PyAudioStream(self.pa_mod, kind, name)


class _PyAudioStream:
    def __init__(self, pa_mod, kind: str, name: str | None) -> None:
        self.pa_mod = pa_mod
        self.pa = pa_mod.PyAudio()
        try:
            mics, loops, wasapi = self._enum()
            pool = mics if kind == "mic" else loops
            dev = None
            if name:
                dev = next((d for d in pool if d["name"] == name), None)
            if dev is None:
                if kind == "mic":
                    idx = wasapi.get("defaultInputDevice", -1)
                    dev = next((d for d in pool if d["index"] == idx), pool[0] if pool else None)
                else:
                    try:
                        dev = self.pa.get_default_wasapi_loopback()
                    except Exception:
                        dev = pool[0] if pool else None
            if dev is None:
                raise CaptureError("no_device")
            self.device = dev
            self.rate = int(dev["defaultSampleRate"])
            self.channels = max(1, int(dev["maxInputChannels"]))
            self.label = dev["name"]
        except Exception:
            self.pa.terminate()
            raise
        self.stream = None

    def _enum(self):
        wasapi = self.pa.get_host_api_info_by_type(self.pa_mod.paWASAPI)
        mics, loops = [], []
        for i in range(self.pa.get_device_count()):
            d = self.pa.get_device_info_by_index(i)
            if d.get("hostApi") != wasapi["index"]:
                continue
            if d.get("isLoopbackDevice"):
                loops.append(d)
            elif d.get("maxInputChannels", 0) > 0:
                mics.append(d)
        return mics, loops, wasapi

    def start(self, on_data: OnData) -> None:
        ch = self.channels

        def _cb(in_data, frame_count, time_info, status):
            try:
                arr = np.frombuffer(in_data, dtype=np.float32).reshape(-1, ch)
                on_data(arr.copy())
            except Exception:
                logger.exception("audio callback failed")
            return (None, self.pa_mod.paContinue)

        with _PA_LOCK:
            self.stream = self.pa.open(
                format=self.pa_mod.paFloat32,
                channels=ch,
                rate=self.rate,
                input=True,
                input_device_index=self.device["index"],
                frames_per_buffer=max(256, self.rate // 20),
                stream_callback=_cb,
            )
            self.stream.start_stream()

    def alive(self) -> bool:
        """False once PortAudio stopped the stream (device unplugged, endpoint invalidated, driver reset)."""
        try:
            return self.stream is not None and bool(self.stream.is_active())
        except Exception:
            return False

    def stop(self) -> None:
        with _PA_LOCK:
            try:
                if self.stream is not None:
                    self.stream.stop_stream()
                    self.stream.close()
            except Exception:
                pass
            self.stream = None
            try:
                self.pa.terminate()
            except Exception:
                pass


# --------------------------------------------------------------------------- soundcard


class _SoundcardBackend:
    name = "soundcard"

    def __init__(self) -> None:
        import soundcard

        self.sc = soundcard

    def list(self, kind: str) -> list[DeviceInfo]:
        sc = self.sc
        if kind == "mic":
            try:
                default = sc.default_microphone().name
            except Exception:
                default = ""
            return [DeviceInfo(f"{self.name}::{m.name}", m.name, self.name, "mic", m.name == default) for m in sc.all_microphones(include_loopback=False)]
        try:
            default_spk = sc.default_speaker().name
        except Exception:
            default_spk = ""
        loops = [m for m in sc.all_microphones(include_loopback=True) if getattr(m, "isloopback", False)]
        return [DeviceInfo(f"{self.name}::{m.name}", m.name, self.name, "loopback", m.name == default_spk) for m in loops]

    def open(self, kind: str, name: str | None) -> "_SoundcardStream":
        sc = self.sc
        dev = None
        if kind == "mic":
            pool = sc.all_microphones(include_loopback=False)
            if name:
                dev = next((m for m in pool if m.name == name), None)
            dev = dev or sc.default_microphone()
        else:
            pool = [m for m in sc.all_microphones(include_loopback=True) if getattr(m, "isloopback", False)]
            if name:
                dev = next((m for m in pool if m.name == name), None)
            if dev is None:
                spk = sc.default_speaker()
                dev = sc.get_microphone(id=str(spk.name), include_loopback=True)
        if dev is None:
            raise CaptureError("no_device")
        return _SoundcardStream(dev)


class _SoundcardStream:
    def __init__(self, dev) -> None:
        self.dev = dev
        self.rate = 48000
        self.label = dev.name
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: list[BaseException] = []

    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._error

    def start(self, on_data: OnData) -> None:
        started = threading.Event()
        error = self._error

        def _run() -> None:
            _com_init()
            try:
                block = self.rate // 20
                with self.dev.recorder(samplerate=self.rate, blocksize=block) as rec:
                    started.set()
                    while not self._stop.is_set():
                        data = rec.record(numframes=block)
                        if data is not None and len(data):
                            on_data(np.asarray(data, dtype=np.float32).reshape(len(data), -1))
            except BaseException as exc:  # noqa: BLE001
                error.append(exc)
                started.set()
                logger.exception("soundcard capture stopped")

        self._thread = threading.Thread(target=_run, name="capture-soundcard", daemon=True)
        self._thread.start()
        started.wait(5)
        if error:
            raise CaptureError(str(error[0]))

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.5)  # loopback record() may block during silence; thread is daemon


# --------------------------------------------------------------------------- sounddevice


class _SounddeviceBackend:
    name = "sounddevice"

    def __init__(self) -> None:
        import sounddevice

        self.sd = sounddevice

    def _inputs(self) -> list[dict]:
        sd = self.sd
        devs = []
        hostapis = sd.query_hostapis()
        preferred = None
        if IS_WIN:
            preferred = next((i for i, h in enumerate(hostapis) if "WASAPI" in h["name"]), None)
        for idx, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] <= 0:
                continue
            if preferred is not None and d["hostapi"] != preferred:
                continue
            devs.append({**d, "index": idx})
        return devs

    def list(self, kind: str) -> list[DeviceInfo]:
        if kind != "mic":
            return []
        default_idx = self.sd.default.device[0] if self.sd.default.device else -1
        return [DeviceInfo(f"{self.name}::{d['name']}", d["name"], self.name, "mic", d["index"] == default_idx) for d in self._inputs()]

    def open(self, kind: str, name: str | None) -> "_SounddeviceStream":
        if kind != "mic":
            raise CaptureError("loopback_unsupported")
        devs = self._inputs()
        dev = next((d for d in devs if d["name"] == name), None) if name else None
        if dev is None:
            default_idx = self.sd.default.device[0]
            dev = next((d for d in devs if d["index"] == default_idx), devs[0] if devs else None)
        if dev is None:
            raise CaptureError("no_device")
        return _SounddeviceStream(self.sd, dev)


class _SounddeviceStream:
    def __init__(self, sd, dev: dict) -> None:
        self.sd = sd
        self.dev = dev
        self.rate = int(dev["default_samplerate"])
        self.label = dev["name"]
        self.stream = None

    def start(self, on_data: OnData) -> None:
        def _cb(indata, frames, time_info, status):
            on_data(np.array(indata, dtype=np.float32, copy=True))

        self.stream = self.sd.InputStream(
            device=self.dev["index"],
            channels=min(2, max(1, int(self.dev["max_input_channels"]))),
            samplerate=self.rate,
            dtype="float32",
            blocksize=self.rate // 20,
            callback=_cb,
        )
        self.stream.start()

    def alive(self) -> bool:
        try:
            return self.stream is not None and bool(self.stream.active)
        except Exception:
            return False

    def stop(self) -> None:
        try:
            if self.stream is not None:
                self.stream.stop()
                self.stream.close()
        except Exception:
            pass
        self.stream = None


# --------------------------------------------------------------------------- public API

_BACKEND_CLASSES = [_PyAudioWPatchBackend, _SoundcardBackend, _SounddeviceBackend] if IS_WIN else [_SoundcardBackend, _SounddeviceBackend]
_backends_cache: list | None = None
_backend_errors: dict[str, str] = {}


def backends() -> list:
    global _backends_cache
    if _backends_cache is None:
        with _PA_LOCK:  # a second caller must wait for the complete list, not get a half-filled one
            if _backends_cache is None:
                found = []
                for cls in _BACKEND_CLASSES:
                    try:
                        found.append(cls())
                    except Exception as exc:
                        _backend_errors[cls.name] = f"{type(exc).__name__}: {exc}"
                _backends_cache = found
    return _backends_cache


def backend_status() -> dict:
    return {"available": [b.name for b in backends()], "errors": dict(_backend_errors)}


def list_devices() -> dict:
    """{"mic": [...], "loopback": [...], "loopback_supported": bool, "backends": {...}}"""
    result: dict = {"mic": [], "loopback": []}
    for kind in ("mic", "loopback"):
        for b in backends():
            try:
                devs = b.list(kind)
            except Exception as exc:
                _backend_errors[f"{b.name}.{kind}"] = str(exc)
                continue
            if devs:
                result[kind] = [d.to_dict() for d in devs]
                break
    result["loopback_supported"] = bool(result["loopback"])
    result["backends"] = backend_status()
    return result


def default_device_name(kind: str) -> str:
    """Name of the current Windows default microphone / speakers, asked live from the OS (soundcard →
    IMMDeviceEnumerator), so a change — headphones plugged in, Bluetooth connected — is noticed while
    recording. "" when it cannot be determined (then the recorder simply does not follow changes)."""
    try:
        sc = next((b.sc for b in backends() if b.name == "soundcard"), None)
        if sc is None:
            return ""
        _com_init()
        dev = sc.default_microphone() if kind == "mic" else sc.default_speaker()
        return str(getattr(dev, "name", "") or "")
    except Exception:
        return ""


def open_capture(kind: str, device_id: str = ""):
    """Open (not yet started) a capture stream. Falls back across backends; raises CaptureError."""
    want_backend, want_name = "", ""
    if device_id and "::" in device_id:
        want_backend, want_name = device_id.split("::", 1)
    ordered = sorted(backends(), key=lambda b: 0 if b.name == want_backend else 1)
    errors = []
    for b in ordered:
        try:
            stream = b.open(kind, want_name or None)
            stream.backend = b.name
            return stream
        except Exception as exc:
            errors.append(f"{b.name}: {exc}")
    raise CaptureError("; ".join(errors) or "no_backend")
