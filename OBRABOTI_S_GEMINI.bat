@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo   IZRIADNO - Avtonomna obrabotka na fakturi s Gemini API
echo ============================================================
python process_gemini.py
echo.
pause
