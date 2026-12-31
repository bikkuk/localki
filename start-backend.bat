@echo off
setlocal EnableExtensions
title RAG Backend (standalone)
echo Starting backend only (debug mode)...

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
set "BACKEND_DIR=%ROOT_DIR%\backend"
set "BACKEND_PY=%BACKEND_DIR%\.venv\Scripts\python.exe"

if not exist "%BACKEND_PY%" (
    echo [ERROR] backend\.venv is missing.
    echo Run setup.bat first.
    pause
    exit /b 1
)

pushd "%BACKEND_DIR%"
set "PYTHONPATH=%BACKEND_DIR%"
"%BACKEND_PY%" -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload --log-level info
set "EXIT_CODE=%ERRORLEVEL%"
popd
exit /b %EXIT_CODE%
