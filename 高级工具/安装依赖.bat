@echo off
chcp 65001 >nul
title 鹿眸智牧 - 运行环境检查
cd /d "%~dp0.."
echo ============================================================
echo   检查交付包内置运行环境（无需联网、无需安装）
echo ============================================================
"%~dp0..\runtime\python.exe" -c "import sys,flask,cv2,numpy,PIL,onnxruntime; print('Python    :',sys.version.split()[0]); print('Flask     :',flask.__version__ if hasattr(flask,'__version__') else 'OK'); print('OpenCV    :',cv2.__version__); print('NumPy     :',numpy.__version__); print('Pillow    :',PIL.__version__); print('ONNXRT    :',onnxruntime.__version__); print('torch loaded:', 'torch' in sys.modules); print('ultralytics loaded:', 'ultralytics' in sys.modules)"
echo.
echo 如需手动重建环境（需联网或自备离线 wheel）：
echo   python -m pip install -r requirements.txt
echo.
pause
