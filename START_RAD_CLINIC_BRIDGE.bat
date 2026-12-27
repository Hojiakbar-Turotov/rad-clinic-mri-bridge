@echo off
title RadClinic MRI Bridge
cd /d "%~dp0"
if exist "D:\BrainMRI_AI\.venv\Scripts\python.exe" (
    "D:\BrainMRI_AI\.venv\Scripts\python.exe" app_gui.py
) else (
    python app_gui.py
)
pause
