@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
title 鹿眸智牧 · 一点就开
cd /d "%~dp0"

set "PY=%~dp0runtime\python.exe"
if not exist "%PY%" goto nopy

rem 已在运行：deer_ctl 自动识别，只打开现有页面，不会重复占摄像头
"%PY%" "%~dp0deer_ctl.py" start %*
set "RC=%ERRORLEVEL%"

if "%RC%"=="0" goto done

echo.
echo   [启动失败] 退出码 %RC%
echo   - 先看上面的提示（体检不过会列出缺什么）
echo   - 日志在 logs\ 目录
echo   - 高级功能都在「高级工具」文件夹里
echo.
pause
exit /b %RC%

:done
echo.
echo   就绪地址：http://127.0.0.1:8765/
echo   停止服务：关闭「鹿眸智牧服务」窗口即可。
ping -n 4 127.0.0.1 >nul
exit /b 0

:nopy
echo   [错误] 缺少 runtime\python.exe，请确认交付包已完整解压。
pause
exit /b 2
