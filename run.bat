@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "main.py"
) else if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" "main.py"
) else (
    echo [错误] 未找到虚拟环境 .venv，请先创建虚拟环境并安装依赖，或直接运行 dist\TimeForge\TimeForge.exe
    pause
)
