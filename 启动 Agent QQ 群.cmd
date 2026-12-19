@echo off
chcp 65001 >nul
setlocal
set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
set "VENV_PY=%APP_DIR%\.venv\Scripts\python.exe"
set "VENV_PYW=%APP_DIR%\.venv\Scripts\pythonw.exe"

if exist "%VENV_PYW%" goto :launch

echo [Agent QQ 群] 未检测到虚拟环境 .venv，正在首次创建并安装依赖...
set "SYS_PY="
where py >nul 2>nul && (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul && set "SYS_PY=py -3"
)
if not defined SYS_PY (
    where python >nul 2>nul && (
        python -c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul && set "SYS_PY=python"
    )
)
if not defined SYS_PY (
    echo [错误] 未找到 Python 3.11+，请先安装 Python 3.11 或直接使用 Release 的免 Python 独立包。
    pause
    exit /b 1
)

%SYS_PY% -m venv "%APP_DIR%\.venv"
if errorlevel 1 (
    echo [错误] 创建虚拟环境失败。
    pause
    exit /b 1
)

"%VENV_PY%" -m pip install --upgrade pip
if exist "%APP_DIR%\requirements.txt" (
    "%VENV_PY%" -m pip install -r "%APP_DIR%\requirements.txt"
    if errorlevel 1 (
        echo [错误] 安装 requirements.txt 依赖失败。
        pause
        exit /b 1
    )
    "%VENV_PY%" -m pip install --no-deps -e "%APP_DIR%"
    if errorlevel 1 (
        echo [注意] editable 安装失败，改为直接以 PYTHONPATH 启动源码。
        set "PYTHONPATH=%APP_DIR%\src"
    )
) else (
    "%VENV_PY%" -m pip install -e "%APP_DIR%"
    if errorlevel 1 (
        echo [错误] 安装依赖失败。
        pause
        exit /b 1
    )
)

:launch
start "" /D "%APP_DIR%" "%VENV_PYW%" -m agent_group.launcher
endlocal
exit /b 0
