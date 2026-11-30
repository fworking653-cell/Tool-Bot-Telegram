@echo off
cd /d "%~dp0"
title A tao Tool TG Bot - Running 24/7

:loop
echo [%date% %time%] Starting Telegram Bot...
python bot.py
echo.
echo [!] Bot stopped or crashed. Restarting in 5 seconds...
timeout /t 5 /nobreak >nul
goto loop