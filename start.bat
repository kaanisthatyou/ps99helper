@echo off
rem Opens the dashboard as its own desktop window (no tabs, no address bar).
cd /d "%~dp0"
start "" pythonw run.py %*
