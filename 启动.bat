@echo off
chcp 65001 >nul
cd /d "%~dp0"

where pythonw >nul 2>nul
if errorlevel 1 (
    echo 未检测到 Python 环境。
    echo 请直接双击打包好的 BingWallpaperSaver.exe，或先运行 打包.bat。
    pause
    exit /b 1
)

start "" pythonw "%~dp0main.py"
