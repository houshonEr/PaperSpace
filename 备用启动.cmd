@echo off
cd /d "%~dp0"
if not exist "runtime\python.exe" (
 echo Download the Windows ZIP from GitHub Releases and extract it first.
 pause
 exit /b 1
)
"runtime\python.exe" -I -B "PaperSpace\start.pyw"
if errorlevel 1 pause
