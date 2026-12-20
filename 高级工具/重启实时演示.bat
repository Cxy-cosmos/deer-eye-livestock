@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
title 鹿眸智牧 - 正在重启
cd /d "%~dp0.."

echo.
echo   ============================================================
echo     鹿眸智牧 . 重启（先安全关闭，再启动，避免抢摄像头）
echo   ============================================================
echo.

"%~dp0..\runtime\python.exe" "%~dp0..\deer_ctl.py" restart %*
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" goto failed

echo   本窗口 3 秒后自动关闭。
ping -n 4 127.0.0.1 >nul
exit /b 0

:failed
echo   重启未完成，日志：%~dp0..\logs
pause
exit /b %RC%
