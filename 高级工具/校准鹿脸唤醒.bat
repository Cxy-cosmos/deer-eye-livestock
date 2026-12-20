@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
setlocal
title 鹿眸智牧 - 鹿脸唤醒校准
cd /d "%~dp0.."

echo.
echo   ============================================
echo     现场校准：边举照片边看数字
echo   ============================================
echo.
echo   每 0.4 秒打一行，重点看三个数：
echo     conf  = 置信度（照片一般 0.7~0.9）
echo     面积  = 占画面比例（照片举到镜头前一般 3%% 以上）
echo     棕色  = 框内鹿毛色占比（真鹿 50%% 以上，桌面 10%% 左右）
echo   把 app\sentry_config.json 里的 conf / min_area / brown
echo   设在你举照片时的数值和桌面数值之间即可。
echo.
echo   按 Ctrl+C 结束；校准不启动服务、不改配置。
echo.

"%~dp0..\runtime\python.exe" "%~dp0..\deer_ctl.py" sentry --foreground --debug --dry-run

echo.
pause
