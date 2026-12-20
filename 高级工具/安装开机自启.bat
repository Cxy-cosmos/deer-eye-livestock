@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
cd /d "%~dp0.."

echo.
echo   正在安装开机自启（看门狗模式：崩溃会自动拉起）...
echo.

if exist "%~dp0..\app\.deer_hold" del "%~dp0..\app\.deer_hold" >nul 2>&1

powershell -NoProfile -ExecutionPolicy Bypass -Command "$p=(Get-Location).Path; $ws=New-Object -ComObject WScript.Shell; $lnk=$env:APPDATA+'\Microsoft\Windows\Start Menu\Programs\Startup\DeerLiveDemo.lnk'; $s=$ws.CreateShortcut($lnk); $s.TargetPath=$p+'\runtime\pythonw.exe'; $s.Arguments='\"'+$p+'\deer_ctl.py\" watch'; $s.WorkingDirectory=$p; $s.WindowStyle=7; $s.Description='Deer Live Demo Watchdog'; $s.Save()" >nul 2>&1

if not exist "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\DeerLiveDemo.lnk" goto failed

echo   已安装开机自启。
echo   - 开机后自动启动服务与大屏
echo   - 服务意外退出会被看门狗自动拉起
echo   - 双击「关闭实时演示.bat」进入人工停止状态，看门狗不再抢拉
echo   - 双击「卸载开机自启.bat」可取消
goto end

:failed
echo   安装失败：请右键本文件，选择“以管理员身份运行”再试一次。

:end
echo.
pause
