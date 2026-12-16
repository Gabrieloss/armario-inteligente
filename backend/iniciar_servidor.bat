@echo off
title PI5 - Servidor da API
cd /d "%~dp0"

echo ==========================================
echo  PI5 - Armario Inteligente
echo ==========================================
echo IP deste PC (use no firmware do ESP32):
ipconfig | findstr /i "IPv4"
echo.
echo Dashboard: http://localhost:8000
echo Para parar: Ctrl+C ou feche esta janela
echo ==========================================
echo.

python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload

pause
