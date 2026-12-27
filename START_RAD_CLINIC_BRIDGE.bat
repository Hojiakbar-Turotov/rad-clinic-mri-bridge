@echo off
title RadClinic MRI Bridge
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" app_gui.py
) else if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" app_gui.py
    pause
) else if exist "D:\BrainMRI_AI\.venv\Scripts\pythonw.exe" (
    start "" "D:\BrainMRI_AI\.venv\Scripts\pythonw.exe" app_gui.py
) else if exist "D:\BrainMRI_AI\.venv\Scripts\python.exe" (
    "D:\BrainMRI_AI\.venv\Scripts\python.exe" app_gui.py
    pause
) else (
    where pythonw >nul 2>nul
    if %errorlevel%==0 (
        start "" pythonw app_gui.py
    ) else (
        python app_gui.py
        pause
    )
)
