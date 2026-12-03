@echo off
chcp 65001 >nul
title OrcaBot - Automacao de Orcamentos no Telegram
cd /d "%~dp0"

echo ============================================================
echo   OrcaBot - Iniciando Bot do Telegram
echo ============================================================
echo.

if not exist ".env" (
    echo [ERRO] Arquivo .env nao encontrado!
    echo Copie o arquivo .env.example para .env e insira seu TELEGRAM_BOT_TOKEN.
    echo.
    pause
    exit /b 1
)

if not exist "venv\Scripts\python.exe" (
    echo [INFO] Ambiente virtual nao encontrado. Criando venv e instalando dependencias...
    python -m venv venv
    venv\Scripts\pip.exe install -r requirements.txt
)

echo [OK] Iniciando bot.py... (Pressione Ctrl + C ou feche esta janela para parar)
echo.
venv\Scripts\python.exe bot.py

echo.
echo [INFO] O bot foi encerrado.
pause
