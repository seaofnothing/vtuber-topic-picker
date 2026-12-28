@echo off
chcp 65001 >nul
cd /d "%~dp0"
if "%~1"=="" (
    echo 请直接把一个录播视频文件（.mp4 / .flv）拖拽到本图标上松手，即可自动切出完整话题！
    pause
    exit /b
)
".venv\Scripts\python.exe" main.py --video "%~1"
pause
