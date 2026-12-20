@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
title 鹿眸智牧 - 正在关闭
cd /d "%~dp0.."

echo.
echo   ============================================================
echo     鹿眸智牧 . 安全关闭
echo     顺序：停采集 - 放摄像头 - 清锁 - 退进程
echo   ============================================================
echo.

"%~dp0..\runtime\python.exe" "%~dp0..\deer_ctl.py" stop
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" goto failed

echo   本窗口 4 秒后自动关闭。
ping -n 5 127.0.0.1 >nul
exit /b 0

:failed
echo   [提示] 有残留未退出，可再运行一次本文件。
pause
exit /b %RC%
