# Server / LAN mode: file transcription, notes, exports and live-caption viewing.
# (Live capture needs a sound card, so it runs on the desktop app, not in a container.)
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HF_HUB_DISABLE_SYMLINKS_WARNING=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libportaudio2 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend ./backend
COPY frontend ./frontend
COPY locales ./locales
COPY glossary ./glossary
COPY launcher.py selfcheck.py ./
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=4)"
VOLUME ["/app/data", "/app/models"]
CMD ["python", "launcher.py", "--mode", "web", "--host", "0.0.0.0", "--port", "8765"]
