@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
chcp 65001 >nul

set "PYTHON_CMD="
python -c "import sys; raise SystemExit(0 if sys.version_info[:2] in [(3, n) for n in range(9, 13)] else 1)" >nul 2>&1
if not errorlevel 1 set "PYTHON_CMD=python"

if not defined PYTHON_CMD (
    for %%V in (3.12 3.11 3.10 3.9) do (
        if not defined PYTHON_CMD (
            py -%%V -c "import sys; raise SystemExit(0)" >nul 2>&1
            if not errorlevel 1 set "PYTHON_CMD=py -%%V"
        )
    )
)

if not defined PYTHON_CMD (
    for %%P in (
        "%LocalAppData%\Programs\Python\Python312\python.exe"
        "%LocalAppData%\Programs\Python\Python311\python.exe"
        "%LocalAppData%\Programs\Python\Python310\python.exe"
        "%LocalAppData%\Programs\Python\Python39\python.exe"
        "%ProgramFiles%\Python312\python.exe"
        "%ProgramFiles%\Python311\python.exe"
        "%ProgramFiles%\Python310\python.exe"
        "%ProgramFiles%\Python39\python.exe"
    ) do (
        if not defined PYTHON_CMD (
            if exist "%%~fP" (
                "%%~fP" -c "import sys; raise SystemExit(0 if sys.version_info[:2] in [(3, n) for n in range(9, 13)] else 1)" >nul 2>&1
                if not errorlevel 1 set "PYTHON_CMD="%%~fP""
            )
        )
    )
)

if not defined PYTHON_CMD (
    echo [ERROR] Supported Python 3.9-3.12 was not found.
    echo [ERROR] Run Run.bat once after installing a supported 64-bit Python.
    pause
    exit /b 1
)

!PYTHON_CMD! -c "import comtypes, win32api, win32clipboard, win32con, win32gui, win32process; from comtypes.client import GetModule; GetModule('UIAutomationCore.dll')" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Built-in controller dependencies are unavailable.
    echo [ERROR] Run Run.bat once to install or repair them.
    pause
    exit /b 1
)

echo [INFO] Starting repository-owned WeChat control diagnostic...
!PYTHON_CMD! scripts\inspect_wechat_native.py %*
set "RESULT=!ERRORLEVEL!"
echo.
echo [INFO] Structured report: %CD%\native_wechat_test_report.json
echo [INFO] Text log: %CD%\native_wechat_test.log
if not "!RESULT!"=="0" echo [ERROR] Diagnostic failed with exit code !RESULT!.
if "!RESULT!"=="0" echo [OK] Diagnostic completed.
pause
exit /b !RESULT!
