@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 VTuber 录播全自动监听切片模式...
".venv\Scripts\python.exe" main.py --watch
pause
