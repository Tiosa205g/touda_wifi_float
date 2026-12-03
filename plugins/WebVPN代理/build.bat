@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build.ps1" %*
if errorlevel 1 (
    echo.
    echo 构建或测试失败，请查看上方输出信息。
    pause
    exit /b 1
)
