@echo off
cd /d "%~dp0"

if not exist ".env" (
  copy ".env.example" ".env" >nul
  echo Создан файл .env. Заполни в нём TG_BOT_TOKEN и TG_USER_ID, затем запусти start.bat снова.
  notepad ".env"
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  py -3 -m venv .venv
  if errorlevel 1 (
    echo Не найден Python 3.10 или новее. Установи Python с python.org и включи Add Python to PATH.
    pause
    exit /b 1
  )
)

".venv\Scripts\python.exe" -c "import ddgs, colorama, PIL, dotenv, requests" >nul 2>nul
if errorlevel 1 (
  echo Устанавливаю библиотеки при первом запуске...
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 (
    echo Не удалось установить библиотеки. Проверь интернет-соединение.
    pause
    exit /b 1
  )
)

".venv\Scripts\python.exe" folkcat_sticker_bot.py
pause
