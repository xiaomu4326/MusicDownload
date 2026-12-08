@echo off
setlocal
cd /d "%~dp0"
title QMC Studio

where python >nul 2>nul
if errorlevel 1 (
  echo [x] 没找到 Python。请先安装 Python 3.10 或更新版本，安装时勾选 "Add python.exe to PATH"。
  pause
  exit /b 1
)

echo 正在启动 QMC Studio 网页界面...
echo 关闭这个窗口即停止服务。
echo.
python "%~dp0run.py" serve %*
if errorlevel 1 (
  echo.
  echo [x] 启动失败，错误信息见上。
  pause
  exit /b 1
)