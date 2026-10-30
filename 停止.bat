@echo off
chcp 65001 >nul 2>nul
title 仓储 AI Agent - 停止
cd /d "%~dp0"

set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)

if not defined PY (
  echo   没有找到 Python。请直接打开任务管理器结束 python.exe。
  pause
  exit /b 1
)

%PY% scripts\launcher.py stop

echo.
pause
exit /b 0
