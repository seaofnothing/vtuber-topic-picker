@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 VTuber 聊天话题挑选台与自动录播监听...
".venv\Scripts\python.exe" server.py
pause
