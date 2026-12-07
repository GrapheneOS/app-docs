@echo off
where py >nul 2>nul && (py -3 "%~dp0gosbuild" %*) || (python "%~dp0gosbuild" %*)
