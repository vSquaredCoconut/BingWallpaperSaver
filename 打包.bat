@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo [1/3] 安装依赖...
python -m pip install --upgrade pyinstaller pillow
if errorlevel 1 goto :err

echo [2/3] 开始打包...
python -m PyInstaller --noconfirm --clean --windowed --onedir --name BingWallpaperSaver main.py
if errorlevel 1 goto :err

echo [3/3] 完成。
echo 绿色版目录：dist\BingWallpaperSaver\
echo 把整个文件夹拷走即可使用，双击 BingWallpaperSaver.exe 运行。
pause
exit /b 0

:err
echo 打包失败，请检查上面的错误信息。
pause
exit /b 1
