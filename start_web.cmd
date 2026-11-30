@echo off
setlocal
set PYTHONUTF8=1
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Python environment not found. Create .venv and install requirements.txt first.
    pause
    exit /b 1
)
"%~dp0.venv\Scripts\python.exe" "%~dp0webapp.py" --open
if errorlevel 1 pause
