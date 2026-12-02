@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 WorkBuddy 对话导出工具...
python main.py serve
pause
