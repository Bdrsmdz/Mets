@echo off
chcp 65001 > nul
title METS - Portable Launcher
if not exist "%~dp0METS.exe" (
    echo METS.exe must be in the same folder as this launcher.
    pause
    exit /b 1
)
"%~dp0METS.exe" %*
if errorlevel 1 pause
