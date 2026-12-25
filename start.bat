@echo off
cd /d "%~dp0"
if not exist .venv (
  echo Dang tao moi truong Python...
  python -m venv .venv
  .venv\Scripts\python -m pip install -q -r requirements.txt
)
if not exist .env copy .env.example .env >nul
.venv\Scripts\python app.py
pause
