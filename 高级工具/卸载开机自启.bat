@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
cd /d "%~dp0.."

set "LNK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\DeerLiveDemo.lnk"

echo.
if not exist "%LNK%" goto nolink
del "%LNK%" >nul 2>&1
echo   已取消开机自启。
goto stopwd

:nolink
echo   当前没有安装开机自启。

:stopwd
echo   正在停止看门狗...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' or Name='python.exe'\" | Where-Object { $_.CommandLine -like '*deer_ctl.py*watch*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
echo   看门狗已停止。

echo.
echo   是否同时关闭正在运行的演示服务？
echo     [Y] 一起关闭     [N] 保留运行
choice /c YN /n /m "   请选择: "
if errorlevel 2 goto end
"%~dp0..\runtime\python.exe" "%~dp0..\deer_ctl.py" stop

:end
echo.
pause
