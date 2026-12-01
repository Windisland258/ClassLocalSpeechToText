"""Multi-threaded model downloader: huggingface.co global CDN first, hf-mirror.com fallback (or $HF_ENDPOINT)."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import shutil
import time
import urllib.request
from pathlib import Path
from typing import Callable

from .config import MODELS_DIR

logger = logging.getLogger("classscribe.downloader")

MODEL_REPOS: dict[str, str] = {
    "sensevoice-small": "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
    "tiny": "Systran/faster-whisper-tiny",
    "base": "Systran/faster-whisper-base",
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "large-v3": "Systran/faster-whisper-large-v3",
}

ProgressFn = Callable[[dict], None]

MODEL_SPECIFIC_FILES: dict[str, list[str]] = {
    "sensevoice-small": ["tokens.txt", "model.int8.onnx"],
}

REQUIRED_FILES = {
    "config.json",
    "model.bin",
    "tokenizer.json",
    "vocabulary.txt",
    "vocabulary.json",
    "preprocessor_config.json",
}

DEFAULT_ENDPOINTS = [
    "https://huggingface.co",
    "https://hf-mirror.com",
]


def _pick_endpoints() -> list[str]:
    custom = os.environ.get("HF_ENDPOINT", "").strip().rstrip("/")
    if custom:
        return [custom] + [e for e in DEFAULT_ENDPOINTS if e != custom]
    # Prefer direct huggingface.co (fast AWS CloudFront CDN in Japan/overseas),
    # with automatic fallback to hf-mirror.com if unreachable.
    return list(DEFAULT_ENDPOINTS)


def _get_repo_files(endpoint: str, repo: str) -> list[str]:
    url = f"{endpoint}/api/models/{repo}"
    req = urllib.request.Request(url, headers={"User-Agent": "ClassScribe/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        meta = json.loads(r.read().decode("utf-8"))
    files = [s["rfilename"] for s in meta.get("siblings", [])]
    return [f for f in files if f in REQUIRED_FILES]


def _probe_file(url: str) -> tuple[str, int, bool]:
    """Resolve redirects once (to final CDN URL) and get Content-Length + Range support."""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "ClassScribe/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        final_url = r.geturl()
        size = int(r.headers.get("Content-Length") or 0)
        accept_ranges = "bytes" in (r.headers.get("Accept-Ranges") or "").lower()
        return final_url, size, accept_ranges


def _download_range(url: str, resolve_url: str, start: int, end: int, out_path: Path, retries: int = 5) -> int:
    expected = end - start + 1
    current_url = url
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                current_url,
                headers={"User-Agent": "ClassScribe/1.0", "Range": f"bytes={start}-{end}"},
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
            if len(data) != expected:
                raise IOError(f"Short read: {len(data)} != {expected}")
            with open(out_path, "r+b") as f:
                f.seek(start)
                f.write(data)
            return len(data)
        except Exception:
            if attempt == retries - 1:
                raise
            # Refresh signed redirect URL on retry in case CDN token expired
            current_url = resolve_url
            time.sleep(1.2 * (attempt + 1))
    return 0


def _download_single_file(
    endpoint: str,
    repo: str,
    filename: str,
    dst_path: Path,
    workers: int = 16,
    on_progress: ProgressFn | None = None,
    model_id: str = "",
) -> None:
    url = f"{endpoint}/{repo}/resolve/main/{filename}"
    final_url, size, accept_ranges = _probe_file(url)

    if dst_path.exists() and size > 0 and dst_path.stat().st_size == size:
        return

    tmp_path = dst_path.with_suffix(dst_path.suffix + ".part")
    t0 = time.time()

    if size < 6 * 1024 * 1024 or not accept_ranges:
        req = urllib.request.Request(final_url, headers={"User-Agent": "ClassScribe/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp_path, "wb") as f:
            shutil.copyfileobj(r, f)
        tmp_path.replace(dst_path)
        return

    with open(tmp_path, "wb") as f:
        f.truncate(size)

    chunk_size = 8 * 1024 * 1024  # 8 MB per parallel HTTP range request
    ranges: list[tuple[int, int]] = []
    pos = 0
    while pos < size:
        end = min(pos + chunk_size - 1, size - 1)
        ranges.append((pos, end))
        pos = end + 1

    done = 0
    last_report = 0.0
    total_mb = size / (1024 * 1024)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_download_range, final_url, url, s, e, tmp_path) for s, e in ranges]
        for fut in concurrent.futures.as_completed(futs):
            done += fut.result()
            now = time.time()
            if on_progress and (now - last_report >= 0.5 or done == size):
                speed = (done / (1024 * 1024)) / max(now - t0, 0.1)
                on_progress({
                    "model": model_id,
                    "file": filename,
                    "stage": "downloading",
                    "pct": round(done / size * 100.0, 1),
                    "done_mb": round(done / 1024 / 1024, 1),
                    "total_mb": round(total_mb, 1),
                    "speed_mbs": round(speed, 2),
                    "host": endpoint.replace("https://", ""),
                })
                last_report = now

    tmp_path.replace(dst_path)
    dt = time.time() - t0
    logger.info("Downloaded %s (%.1f MB) in %.1fs (%.2f MB/s)", filename, total_mb, dt, total_mb / max(dt, 0.1))


def is_model_downloaded(model_id: str) -> bool:
    dst_dir = MODELS_DIR / model_id
    if model_id == "sensevoice-small":
        return (dst_dir / "model.int8.onnx").exists() and (dst_dir / "tokens.txt").exists()
    return (dst_dir / "model.bin").exists() and (dst_dir / "config.json").exists()


def ensure_model_downloaded(
    model_id: str,
    on_progress: ProgressFn | None = None,
    workers: int = 16,
) -> Path:
    """Ensure model exists in local models/<model_id>, downloading via 16-thread CDN if needed."""
    dst_dir = MODELS_DIR / model_id
    if is_model_downloaded(model_id):
        return dst_dir

    repo = MODEL_REPOS.get(model_id)
    if not repo:
        raise ValueError(f"未知模型: {model_id}")

    dst_dir.mkdir(parents=True, exist_ok=True)
    # Clean any stale partial files from interrupted downloads
    for part in dst_dir.glob("*.part"):
        try:
            part.unlink()
        except OSError:
            pass

    last_err: Exception | None = None
    for ep in _pick_endpoints():
        try:
            if on_progress:
                on_progress({"model": model_id, "stage": "connecting", "pct": 0, "host": ep.replace("https://", "")})
            files = MODEL_SPECIFIC_FILES.get(model_id) or _get_repo_files(ep, repo)
            # small files first, model weights last (so progress reflects the big file)
            files = sorted(files, key=lambda f: (f in ("model.bin", "model.int8.onnx"), f))
            for fn in files:
                _download_single_file(ep, repo, fn, dst_dir / fn, workers=workers, on_progress=on_progress, model_id=model_id)
            if is_model_downloaded(model_id):
                return dst_dir
        except Exception as exc:
            logger.warning("Endpoint %s failed for %s: %s", ep, model_id, exc)
            last_err = exc

    raise RuntimeError(f"模型 {model_id} 下载失败: {last_err}")
