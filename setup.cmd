@echo off
setlocal
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"

echo ============================================
echo  Подготовка окружения проекта
echo ============================================
echo.

if exist ".venv\Scripts\python.exe" goto install

set "PY="
py -3.12 -V >nul 2>&1
if not errorlevel 1 set "PY=py -3.12"
if defined PY goto makeenv
py -3 -V >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if defined PY goto makeenv
python -V >nul 2>&1
if not errorlevel 1 set "PY=python"

:makeenv
if not defined PY goto nopython

echo Создаю .venv через: %PY%
%PY% -m venv .venv
if errorlevel 1 goto venvfail
goto install

:install
echo Устанавливаю зависимости из requirements.txt ...
".venv\Scripts\python.exe" -m pip install --upgrade pip --quiet
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto pipfail

if not exist ".env" (
    copy /y ".env.example" ".env" >nul
    echo.
    echo Создан файл .env - впишите в него API-ключи.
)
if not exist "config.json" (
    copy /y "config.example.json" "config.json" >nul
    echo Создан config.json из шаблона.
)

echo.
echo ============================================
echo  Готово. Запускайте start_web.cmd
echo ============================================
pause
exit /b 0

:nopython
echo.
echo Python не найден.
echo Установите Python 3.12 с https://www.python.org/downloads/
echo При установке обязательно отметьте "Add python.exe to PATH".
echo.
pause
exit /b 1

:venvfail
echo.
echo Не удалось создать .venv.
pause
exit /b 1

:pipfail
echo.
echo Не удалось установить зависимости. Проверьте интернет-соединение.
pause
exit /b 1
