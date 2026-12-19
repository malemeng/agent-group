@echo off
chcp 65001 >nul
setlocal
start "" /D "f:\dev\agent-group" "f:\dev\agent-group\.venv\Scripts\pythonw.exe" -m agent_group.launcher
endlocal
exit /b 0
