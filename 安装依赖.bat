@echo off
chcp 65001 >nul
title RNA Companion - 安装依赖
echo == RNA Companion 首次安装：创建虚拟环境并安装后端依赖 ==
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo 未检测到 Python。请先安装 Python 3.12，安装时勾选 "Add python.exe to PATH"。
    echo 下载地址: https://www.python.org/downloads/release/python-31210/
    pause
    exit /b 1
)
python --version

set "PYTHONUTF8=1"
set "BACKEND=%~dp0backend_v2"
if not exist "%BACKEND%\app\main.py" set "BACKEND=%~dp0backend"
if not exist "%BACKEND%\app\main.py" ( echo 找不到新版后端 & pause & exit /b 1 )
cd /d "%BACKEND%" || exit /b 1

if not exist .venv (
    echo 创建新版后端虚拟环境 ...
    python -m venv .venv
    if errorlevel 1 ( echo 虚拟环境创建失败 & pause & exit /b 1 )
)

echo 安装后端依赖（几分钟）...
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 ( echo 依赖安装失败，请检查网络后重新运行本脚本 & pause & exit /b 1 )

echo.
echo 依赖安装完成。启动应用后在设置中配置模型连接。
pause
