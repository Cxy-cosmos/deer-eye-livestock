@echo off
chcp 936 >nul
set "PYTHONIOENCODING=gbk"
title Deer Live Demo
"%~dp0..\runtime\python.exe" "%~dp0..\deer_ctl.py" start %*