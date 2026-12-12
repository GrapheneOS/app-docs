@echo off
where py >nul 2>nul
if errorlevel 1 (
    python "%~dp0gosbuild" %*
) else (
    py -3 "%~dp0gosbuild" %*
)
exit /b %errorlevel%
