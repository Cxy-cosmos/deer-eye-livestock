@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
title 鹿眸智牧 - 运行状态
cd /d "%~dp0.."

"%~dp0..\runtime\python.exe" "%~dp0..\deer_ctl.py" status

echo.
echo   --------------------------------------------
echo   启动：启动实时演示.bat    关闭：关闭实时演示.bat
echo   体检：runtime\python.exe deer_ctl.py doctor
echo   --------------------------------------------
echo.
pause
