@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 人物分类图库 · 工作站
set "PY=backend\.venv\Scripts\python.exe"
if exist "python\python.exe" set "PY=python\python.exe"
if not exist "%PY%" (
    echo 未找到运行环境，请先运行 setup.bat
    pause
    exit /b 1
)
"%PY%" -B -X utf8 scripts\launch.py %*
if errorlevel 1 (
    echo 启动失败，请检查配置文件、端口和依赖。
    pause
    exit /b 1
)
