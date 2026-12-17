@echo off
chcp 65001 > nul
title METS - Marine Engineering Training Simulator
where python >nul 2>&1
if errorlevel 1 (
    echo Install Python 3.10 or later to start METS from source.
    pause
    exit /b 1
)
python "%~dp0run_simulator.py" %*
if errorlevel 1 pause
