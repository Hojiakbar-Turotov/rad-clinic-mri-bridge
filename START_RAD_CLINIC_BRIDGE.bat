@echo off
title RadClinic MRI Bridge
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" app_gui.py
) else if exist "D:\BrainMRI_AI\.venv\Scripts\python.exe" (
    "D:\BrainMRI_AI\.venv\Scripts\python.exe" app_gui.py
) else (
    python app_gui.py
)
pause
