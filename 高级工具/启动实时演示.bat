@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
title 鹿眸智牧 - 启动中
cd /d "%~dp0.."

set "PY=%~dp0..\runtime\python.exe"

if not exist "%PY%" goto nopy

"%PY%" "%~dp0..\deer_ctl.py" start %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" goto ok
if "%RC%"=="2" echo   体检未通过：请检查上面的 [!!] 项。
if "%RC%"=="4" echo   启动超时：可双击「查看运行状态.bat」，或查看 logs 目录。
echo   详情日志：%~dp0..\logs
echo.
pause
exit /b %RC%

:ok
echo   本窗口 3 秒后自动关闭。
ping -n 4 127.0.0.1 >nul
exit /b 0

:nopy
echo.
echo   [错误] 缺少 runtime\python.exe
echo   请确认交付包已完整解压（不要只复制部分文件）。
echo.
pause
exit /b 2
