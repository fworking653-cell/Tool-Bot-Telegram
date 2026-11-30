@echo off
title Install Requirements for Tool TG Bot
cd /d "%~dp0"
echo ====================================================
echo  Installing dependencies for Tool TG Bot Manager...
echo ====================================================
python -m pip install --upgrade pip
pip install -r requirements.txt
echo ====================================================
echo  Setup Completed Successfully!
echo  You can now launch A_tao_Tool_TG_Manager.exe
echo ====================================================
pause
