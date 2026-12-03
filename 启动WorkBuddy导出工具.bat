@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 AI 对话导出工具 (WorkBuddy / Antigravity / DeepSeek Harness / CodeBuddy)...
python -m wb_export serve
pause
