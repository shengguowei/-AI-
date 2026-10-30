@echo off
chcp 65001 >nul 2>nul
title 仓储 AI Agent - 运行中（关闭此窗口即停止）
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
  echo.
  echo   [XX] 没有找到 Python，无法启动。
  echo        请先安装 Python 3.11 或更新版本：
  echo        https://www.python.org/downloads/
  echo        安装时务必勾选 "Add Python to PATH"。
  echo.
  pause
  exit /b 1
)

REM 前台运行：这个窗口就是服务本体，关掉窗口服务即停止。
REM 不占窗口的后台模式：python scripts\launcher.py start --background
%PY% scripts\launcher.py start %*

REM 正常结束时启动器自己会提示「按回车关闭」，这里只兜底异常退出。
if errorlevel 1 (
  echo.
  echo   启动失败。把上面这段信息发给我即可定位原因。
  echo.
  pause
)
exit /b 0
