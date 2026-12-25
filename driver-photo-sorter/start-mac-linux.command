#!/bin/sh
cd "$(dirname "$0")" || exit 1
[ -x .venv/bin/python ] || python3 -m venv .venv || { echo "Install Python 3.10 or newer from python.org first."; exit 1; }
.venv/bin/python -m pip install -q -r requirements.txt && exec .venv/bin/python app.py
