@echo off
setlocal EnableExtensions EnableDelayedExpansion
title RAG Workstation - Setup

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
set "BACKEND_DIR=%ROOT_DIR%\backend"
set "FRONTEND_DIR=%ROOT_DIR%\frontend"
set "ELECTRON_DIR=%ROOT_DIR%\electron"
set "VENV_DIR=%BACKEND_DIR%\.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "VENV_PIP=%VENV_DIR%\Scripts\pip.exe"

echo ============================================
echo  RAG Workstation - First-time Setup
echo ============================================
echo.

call :find_python
if errorlevel 1 goto :fail

echo [OK] Python found: %PYTHON_CMD%

node --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Node.js not found. Install from https://nodejs.org
    goto :pause_fail
)
echo [OK] Node.js found

if not defined RAG_OLLAMA_BASE_URL set "RAG_OLLAMA_BASE_URL=http://127.0.0.1:11434"
curl -s %RAG_OLLAMA_BASE_URL%/api/tags >nul 2>&1
if errorlevel 1 (
    echo [WARN] Ollama not running. Start Ollama and make sure you have pulled:
    echo        ollama pull nomic-embed-text
    echo        ollama pull qwen2.5:14b
    echo.
    echo  Press any key to continue anyway...
    pause >nul
) else (
    echo [OK] Ollama running
)

echo.
echo Creating backend virtual environment...
if not exist "%VENV_PY%" (
    pushd "%BACKEND_DIR%"
    %PYTHON_CMD% -m venv .venv
    if errorlevel 1 (
        popd
        echo [ERROR] Failed to create backend virtual environment
        goto :pause_fail
    )
    popd
)
echo [OK] Virtual environment ready

echo.
echo Upgrading pip...
"%VENV_PY%" -m pip install --upgrade pip setuptools wheel
if errorlevel 1 (
    echo [ERROR] Failed to upgrade pip
    goto :pause_fail
)

echo.
echo Installing Python dependencies into backend\.venv...
pushd "%BACKEND_DIR%"
"%VENV_PIP%" install -r requirements.txt
if errorlevel 1 (
    popd
    echo [ERROR] pip install failed
    goto :pause_fail
)
popd
echo [OK] Python deps installed

echo.
echo Installing Node dependencies (frontend)...
pushd "%FRONTEND_DIR%"
call npm install
if errorlevel 1 (
    popd
    echo [ERROR] npm install failed in frontend
    goto :pause_fail
)
echo Building frontend...
call npm run build
if errorlevel 1 (
    popd
    echo [ERROR] frontend build failed
    goto :pause_fail
)
popd
echo [OK] Frontend built

echo.
echo Installing Electron deps...
pushd "%ELECTRON_DIR%"
call npm install
if errorlevel 1 (
    popd
    echo [ERROR] npm install failed in electron
    goto :pause_fail
)
popd
echo [OK] Electron deps installed

echo.
echo ============================================
echo TESSERACT OCR - REQUIRED FOR IMAGE SUPPORT
echo ============================================
echo.
echo To enable image OCR, install Tesseract for Windows:
echo   1. Go to: https://github.com/UB-Mannheim/tesseract/wiki
echo   2. Download the latest Windows installer
echo   3. During install, select: German language pack + English language pack
echo   4. Default install path: C:\Program Files\Tesseract-OCR
echo.
echo If you skip this step, PDF/DOCX/EPUB/PPTX/HTML/TXT still work normally.
echo Image upload will show a clear error message until Tesseract is installed.
echo ============================================
echo.
echo.
echo ============================================
echo FFMPEG - REQUIRED FOR AUDIO SUPPORT
echo ============================================
echo.
echo To enable audio transcription, install ffmpeg for Windows:
echo   1. Go to: https://ffmpeg.org/download.html
echo   2. Download a Windows build (e.g. from gyan.dev)
echo   3. Extract and add the bin folder to your system PATH
echo.
echo If you skip this step, audio upload will show a clear error message.
echo ============================================
echo.
echo.
echo ============================================
echo  Setup complete! Run start.bat to launch.
echo  Backend Python: %VENV_PY%
echo ============================================
pause
exit /b 0

:find_python
set "PYTHON_CMD="
py -3.10 --version >nul 2>&1
if not errorlevel 1 (
    set "PYTHON_CMD=py -3.10"
    exit /b 0
)
py -3 --version >nul 2>&1
if not errorlevel 1 (
    set "PYTHON_CMD=py -3"
    exit /b 0
)
python --version >nul 2>&1
if not errorlevel 1 (
    set "PYTHON_CMD=python"
    exit /b 0
)
echo [ERROR] Python 3.10+ not found. Install from https://python.org
exit /b 1

:pause_fail
pause
:fail
exit /b 1
