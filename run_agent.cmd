@echo off
setlocal
set PYTHONUTF8=1
echo [%date% %time%] Запуск агента >> "%~dp0agent.log"
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Не найдена .venv. Создайте окружение и установите зависимости. >> "%~dp0agent.log"
    exit /b 1
)
"%~dp0.venv\Scripts\python.exe" "%~dp0agent.py" >> "%~dp0agent.log" 2>&1
exit /b %errorlevel%
