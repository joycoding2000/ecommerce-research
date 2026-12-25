@echo off
cd /d "%~dp0"
python -c "import sys" >nul 2>nul
if not errorlevel 1 (
  python app.py
) else (
  py -3 app.py
)
pause
