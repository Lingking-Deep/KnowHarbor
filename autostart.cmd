@echo off
rem KnowHarbor autostart wrapper (ASCII only; the root path is derived from %~dp0)
start "" powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0autostart.ps1" -Root "%~dp0"
exit /b 0
