@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
title 鹿眸智牧 - 鹿脸唤醒自测
cd /d "%~dp0.."

echo.
echo   用"素材\轨迹"里的视频顶替摄像头，验证"看到鹿 -^> 触发"链路。
echo   素材里的鹿离镜头很远（约占画面 2.6%%），画面变化也小（约 2%%），
echo   所以这里临时把面积门槛放到 2%%、变化门槛放到 1%%；
echo   真机举照片会自然满足 3%% / 4%% 的默认门槛。
echo.
echo   本次只记录、不启动服务，跑完自动退出。
echo.

"%~dp0..\runtime\python.exe" "%~dp0..\deer_ctl.py" sentry --foreground --source "素材\轨迹" --dry-run --min-area 0.02 --box-motion 0.01 --debug

echo.
echo   上面出现"[触发]"字样即说明链路正常。
echo.
pause
