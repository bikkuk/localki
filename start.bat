@echo off
setlocal EnableExtensions
title RAG Workstation
echo Starting RAG Workstation...

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
set "BACKEND_VENV_PY=%ROOT_DIR%\backend\.venv\Scripts\python.exe"

if not exist "%BACKEND_VENV_PY%" (
    echo [ERROR] backend\.venv is missing.
    echo Run setup.bat first, or delete backend\.venv and rerun setup if it is broken.
    pause
    exit /b 1
)

pushd "%ROOT_DIR%\electron"
set "RAG_BACKEND_PYTHON=%BACKEND_VENV_PY%"
call npx electron .
popd
exit /b %errorlevel%
