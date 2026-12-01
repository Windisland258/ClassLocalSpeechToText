#!/usr/bin/env bash
# ClassScribe developer launcher (macOS / Linux). PC-audio loopback capture is Windows-only;
# on macOS use a virtual device such as BlackHole and pick it as the microphone.
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
  .venv/bin/python -m pip install -r requirements-optional.txt || true
fi
if [ "$1" = "check" ]; then shift; exec .venv/bin/python selfcheck.py "$@"; fi
if [ "$1" = "web" ]; then exec .venv/bin/python launcher.py --mode web; fi
exec .venv/bin/python launcher.py --mode desktop
