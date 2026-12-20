@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
title 鹿眸智牧 - 关闭鹿脸唤醒
cd /d "%~dp0.."

"%~dp0..\runtime\python.exe" "%~dp0..\deer_ctl.py" sentry --stop

echo.
echo   摄像头已交还系统，演示服务不受影响。
echo.
pause
