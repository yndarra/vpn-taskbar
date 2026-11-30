@echo off
chcp 65001 >nul
rem Установка VPN Taskbar: ярлыки в автозагрузке и меню Пуск, запуск виджета.
where py >nul 2>nul && (set "PY=py") || (set "PY=python")
%PY% -X utf8 "%~dp0install.py" %*
pause
