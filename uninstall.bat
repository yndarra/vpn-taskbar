@echo off
chcp 65001 >nul
rem Убрать ярлыки VPN Taskbar и закрыть виджет (настройки в %LOCALAPPDATA%\vpn-taskbar остаются).
where py >nul 2>nul && (set "PY=py") || (set "PY=python")
%PY% -X utf8 "%~dp0install.py" --uninstall
pause
