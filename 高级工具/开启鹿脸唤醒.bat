@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
title 鹿眸智牧 - 鹿脸唤醒
cd /d "%~dp0.."

echo.
echo   ============================================
echo     鹿脸唤醒：镜头里出现鹿，演示自己启动
echo   ============================================
echo.
echo   怎么用
echo     1. 这个窗口提示"哨兵已启动"后就能关掉，后台继续看门
echo     2. 对着摄像头举起一张梅花鹿的照片（手机屏幕、打印纸都行）
echo     3. 停留约 1 秒，自动打开大屏，小鹿第一句：
echo        "哎？镜头里有鹿——我自己就醒了。"
echo.
echo   为什么不会乱启动（四项同时成立才算）
echo     1. 置信度 0.62 以上
echo     2. 目标占画面 3%% 以上（举到镜头前的照片实测 3~8%%）
echo     3. 框内棕黄色像素 25%% 以上（鹿毛 50~80%%，人/墙/杂物接近 0）
echo     4. 举过来时框内确实有变化，且持续 1 秒以上（手扫过不算）
echo.
echo   阈值都在 app\sentry_config.json，现场可用「校准鹿脸唤醒.bat」边举边调。
echo   摄像头同一时间只给一个程序用：演示服务运行时哨兵自动让位。
echo.

"%~dp0..\runtime\python.exe" "%~dp0..\deer_ctl.py" sentry

echo.
echo   本窗口可以直接关掉，哨兵在后台运行。
echo   查看状态：查看运行状态.bat      停止：关闭鹿脸唤醒.bat
echo.
pause
