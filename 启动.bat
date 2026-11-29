@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 直播哨兵 LiveSentinel

echo.
echo   ==============================================
echo      直播哨兵 LiveSentinel  -  抖音直播自动录制
echo   ==============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo   [错误] 没有找到 Python。
    echo.
    echo   请先安装 Python 3.9 或更高版本：
    echo     https://www.python.org/downloads/
    echo   安装时务必勾选 "Add Python to PATH"。
    echo.
    pause
    exit /b 1
)

if exist "ffmpeg.exe" (
    echo   [信息] 已使用程序目录中的 ffmpeg.exe
) else (
    where ffmpeg >nul 2>nul
    if errorlevel 1 (
        echo   [警告] 没有找到 FFmpeg，录制会失败。
        echo   解决办法：下载 ffmpeg.exe 放到本目录下，
        echo   或安装后将其加入系统 PATH。
        echo.
    )
)

echo   正在启动控制台，浏览器会自动打开...
echo   关闭此窗口即可退出程序。
echo.

python app.py --start

echo.
echo   程序已退出。
pause
