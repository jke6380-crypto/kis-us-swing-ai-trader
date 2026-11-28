@echo off
title KIS US Stock (NASDAQ/NYSE) Swing AI Agent & Dashboard (Port 8502)

set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"

if not exist "%PY_EXE%" (
    echo [ERROR] Python 3.12 not found at "%PY_EXE%"
    pause
    exit /b 1
)

echo ========================================================
echo   1. Starting Background US Stock Swing AI Auto-Trader...
echo ========================================================
start "KIS_US_AI_AutoTrader" /min "%PY_EXE%" auto_trader.py --daemon

echo ========================================================
echo   2. Starting KIS US Stock Web Dashboard (Port 8502)...
echo ========================================================
"%PY_EXE%" -m streamlit run app.py --server.port 8502
pause
