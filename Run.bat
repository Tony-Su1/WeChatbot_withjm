@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
chcp 65001 >nul

set "PYTHON_CMD="
set "OPTIONAL_DEPS_FAILED=0"
set "NATIVE_CONTROL_WARN=0"

echo ============================================================
echo  WeChatbot Lite Control Panel
echo  Repository-owned Windows control layer
echo ============================================================
echo.

call :detect_wechat
call :find_python
if errorlevel 1 goto :fatal

call :check_python_version
if errorlevel 1 goto :fatal

call :ensure_pip
if errorlevel 1 goto :fatal

call :ensure_required_dependencies
if errorlevel 1 goto :fatal

call :ensure_optional_dependencies
call :validate_native_controller

echo.
echo [INFO] Project update checks are disabled.
if "!OPTIONAL_DEPS_FAILED!"=="1" (
    echo [WARN] Optional OCR or JM dependencies are incomplete.
)
if "!NATIVE_CONTROL_WARN!"=="1" (
    echo [WARN] The control panel can start, but WeChat control may be unavailable.
)
if /i "%WECHATBOT_PREPARE_ONLY%"=="1" (
    echo [OK] Startup preparation check completed.
    exit /b 0
)
echo [INFO] Starting control panel at http://localhost:5000/
echo.

!PYTHON_CMD! config_editor.py
set "APP_EXIT=!ERRORLEVEL!"
echo.
echo [INFO] Control panel exited with code !APP_EXIT!.
if not "!APP_EXIT!"=="0" pause
exit /b !APP_EXIT!

:detect_wechat
set "WECHAT_VERSION="
for %%K in (
    "HKLM\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Weixin"
    "HKLM\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\WeChat"
    "HKCU\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Weixin"
    "HKCU\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\WeChat"
) do (
    if not defined WECHAT_VERSION (
        for /f "tokens=2,*" %%A in ('reg query %%K /v DisplayVersion 2^>nul ^| find "DisplayVersion"') do (
            set "WECHAT_VERSION=%%B"
        )
    )
)
if defined WECHAT_VERSION (
    echo [OK] WeChat installation detected: !WECHAT_VERSION!
) else (
    echo [WARN] WeChat version was not found in the registry.
    echo [WARN] Portable installations are supported, but WeChat must be open and logged in.
)
exit /b 0

:find_python
python -c "import sys; raise SystemExit(0 if sys.version_info[:2] in [(3, n) for n in range(9, 13)] else 1)" >nul 2>&1
if not errorlevel 1 (
    set "PYTHON_CMD=python"
    exit /b 0
)
for %%V in (3.12 3.11 3.10 3.9) do (
    if not defined PYTHON_CMD (
        py -%%V -c "import sys; raise SystemExit(0)" >nul 2>&1
        if not errorlevel 1 set "PYTHON_CMD=py -%%V"
    )
)
if defined PYTHON_CMD exit /b 0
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
if defined PYTHON_CMD exit /b 0
echo [ERROR] Python was not found.
echo [ERROR] Install 64-bit Python 3.9-3.12. Enabling "Add Python to PATH" is recommended.
exit /b 1

:check_python_version
for /f "delims=" %%V in ('!PYTHON_CMD! -c "import platform; print(platform.python_version())"') do set "PYTHON_VERSION=%%V"
echo [INFO] Python !PYTHON_VERSION!
!PYTHON_CMD! -c "import sys; raise SystemExit(0 if sys.version_info[:2] in [(3, n) for n in range(9, 13)] else 1)"
if errorlevel 1 (
    echo [ERROR] Unsupported Python !PYTHON_VERSION!.
    echo [ERROR] Supported versions: Python 3.9-3.12.
    exit /b 1
)
exit /b 0

:ensure_pip
!PYTHON_CMD! -m pip --version >nul 2>&1
if errorlevel 1 (
    echo [INFO] pip is missing; attempting Python's bundled ensurepip.
    !PYTHON_CMD! -m ensurepip --upgrade
)
!PYTHON_CMD! -m pip --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] pip is unavailable for the selected Python installation.
    exit /b 1
)
exit /b 0

:ensure_required_dependencies
!PYTHON_CMD! -c "import flask, flask_cors, comtypes, PIL, typing_extensions, win32api, win32clipboard, win32con, win32gui, win32process, openai, werkzeug, psutil, filelock, requests, bs4, lxml, docx, fitz, pypdf, openpyxl, reportlab" >nul 2>&1
if not errorlevel 1 (
    echo [OK] Required Python dependencies are available.
    exit /b 0
)

echo [INFO] Installing missing required dependencies...
!PYTHON_CMD! -m pip install -r requirements.txt --find-links "%CD%\libs" --prefer-binary
if errorlevel 1 (
    echo [ERROR] Required dependency installation failed.
    echo [ERROR] Check the network connection and requirements.txt, then run Run.bat again.
    exit /b 1
)

!PYTHON_CMD! -c "import flask, flask_cors, comtypes, PIL, typing_extensions, win32api, win32clipboard, win32con, win32gui, win32process, openai, werkzeug, psutil, filelock, requests, bs4, lxml, docx, fitz, pypdf, openpyxl, reportlab" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Required modules still cannot be imported after installation.
    exit /b 1
)
echo [OK] Required dependencies installed.
exit /b 0

:ensure_optional_dependencies
if not exist requirements-optional.txt exit /b 0
!PYTHON_CMD! -c "import rapidocr_onnxruntime, jmcomic, img2pdf" >nul 2>&1
if not errorlevel 1 (
    echo [OK] Optional OCR and JM dependencies are available.
    exit /b 0
)
echo [INFO] Installing optional OCR and JM dependencies...
!PYTHON_CMD! -m pip install -r requirements-optional.txt --prefer-binary
if errorlevel 1 (
    set "OPTIONAL_DEPS_FAILED=1"
    echo [WARN] Optional dependency installation failed; core Bot features remain available.
) else (
    echo [OK] Optional OCR and JM dependencies installed.
)
exit /b 0

:validate_native_controller
if exist scripts\repair_pywin32.py (
    !PYTHON_CMD! scripts\repair_pywin32.py --quiet
) else (
    !PYTHON_CMD! -c "import comtypes, win32api, win32clipboard, win32con, win32gui, win32process; from comtypes.client import GetModule; GetModule('UIAutomationCore.dll')" >nul 2>&1
)
if errorlevel 1 (
    set "NATIVE_CONTROL_WARN=1"
    echo [WARN] Built-in WeChat controller dependency validation failed.
    echo [WARN] Run: !PYTHON_CMD! scripts\repair_pywin32.py
) else (
    echo [OK] Built-in WeChat controller dependencies are ready.
)
exit /b 0

:fatal
echo.
echo [FAILED] Startup preparation did not complete.
pause
exit /b 1
