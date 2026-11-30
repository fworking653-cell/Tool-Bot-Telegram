@echo off
title A tao Tool TG - Manager Launcher
cd /d "%~dp0"
if exist "dist\A_tao_Tool_TG_Manager\A_tao_Tool_TG_Manager.exe" (
    start "" "dist\A_tao_Tool_TG_Manager\A_tao_Tool_TG_Manager.exe"
) else (
    start "" pythonw gui_app.py
)
exit
