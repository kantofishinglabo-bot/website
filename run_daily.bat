@echo off
chcp 65001 > nul
cd /d "C:\Users\Daizo Kobayashi\OneDrive\Desktop\tokyo-bay-tachiuo"

if not exist "logs" mkdir "logs"

echo ================================================== >> "logs\daily_run.log"
echo [START] %date% %time% >> "logs\daily_run.log"

py -3 collect_daily.py >> "logs\daily_run.log" 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] collect_daily.py failed with code %errorlevel% >> "logs\daily_run.log"
    exit /b %errorlevel%
)

py -3 predict_weekend.py >> "logs\daily_run.log" 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] predict_weekend.py failed with code %errorlevel% >> "logs\daily_run.log"
    exit /b %errorlevel%
)

echo [SUCCESS] %date% %time% >> "logs\daily_run.log"