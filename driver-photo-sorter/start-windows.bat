@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe py -3 -m venv .venv
if not exist .venv\Scripts\python.exe (echo Install Python 3.10 or newer from python.org first. & pause & exit /b 1)
.venv\Scripts\python -m pip install -q -r requirements.txt
.venv\Scripts\python app.py
pause
