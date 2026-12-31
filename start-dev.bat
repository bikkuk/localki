@echo off
setlocal EnableExtensions
title RAG Workstation - DEV MODE
echo Starting in DEV mode (Vite hot-reload)...

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
set "BACKEND_VENV_PY=%ROOT_DIR%\backend\.venv\Scripts\python.exe"

if not exist "%BACKEND_VENV_PY%" (
    echo [ERROR] backend\.venv is missing.
    echo Run setup.bat first.
    pause
    exit /b 1
)

start "RAG Frontend" /min cmd /c "cd /d ""%ROOT_DIR%\frontend"" && npm run dev"
timeout /t 3 /nobreak >nul

pushd "%ROOT_DIR%\electron"
set NODE_ENV=development
set "RAG_BACKEND_PYTHON=%BACKEND_VENV_PY%"
call npx electron . --dev
set "EXIT_CODE=%ERRORLEVEL%"
popd
exit /b %EXIT_CODE%
